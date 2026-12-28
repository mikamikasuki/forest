"""Reproduce a failed retrain with the actual local experiment pipeline."""
import json
import multiprocessing
import sys

import numpy as np
import pandas as pd
import pytest

from research.experiments import case


@pytest.fixture
def prepared_case(tmp_path, monkeypatch):
    rows = 240
    frame = pd.DataFrame({'feature': np.arange(rows) / rows, 'target': np.arange(rows) % 2})
    monkeypatch.setattr(case, '_download_dataset', lambda _name, _cache: (frame, rows))
    options = {
        'datasets': ['adult'], 'seeds': [7], 'c_grid': [0.1], 'hgb_iterations': 3,
        'bootstrap_samples': 100, 'calibration_budgets': [], 'n_threads': 1,
    }
    case.prepare(tmp_path, options)
    return tmp_path


def test_evaluate_requires_successful_retraining_after_fit_failure(prepared_case, monkeypatch):
    tmp_path = prepared_case
    case.train(tmp_path)
    assert case.evaluate(tmp_path)['status'] == 'ANALYZED'
    manifest = tmp_path / 'training.json'
    probabilities = tmp_path / 'probabilities_adult_7.npz'
    recorded_manifest = manifest.read_bytes()
    recorded_probabilities = probabilities.read_bytes()
    analysis = tmp_path / 'analysis_config.json'
    original_analysis = analysis.read_bytes()

    def fail_fit(*_args, **_kwargs):
        raise RuntimeError('Injected first estimator fit failure')

    overrides = {'c_grid': [10.0]}
    with monkeypatch.context() as failing:
        failing.setattr(case.LogisticRegression, 'fit', fail_fit)
        with pytest.raises(RuntimeError, match='Injected first estimator fit failure'):
            case.train(tmp_path, overrides)
    assert manifest.read_bytes() == recorded_manifest
    assert probabilities.read_bytes() == recorded_probabilities

    with pytest.raises(ValueError, match='training attempt did not complete'):
        case.evaluate(tmp_path)
    assert analysis.read_bytes() == original_analysis

    records = case.train(tmp_path, overrides)
    assert records[0]['selected_c'] == 10.0
    assert case.evaluate(tmp_path, {'bootstrap_samples': 101})['status'] == 'ANALYZED'
    with pytest.raises(ValueError, match='training configuration changed'):
        case.evaluate(tmp_path, {'c_grid': [20.0]})

    # Previously completed protocol 2 directories have no attempt receipt.
    (tmp_path / 'training_attempt.json').unlink()
    assert case.evaluate(tmp_path)['status'] == 'ANALYZED'
    snapshot = tmp_path / 'reevaluated'
    snapshot.mkdir()
    assert case.evaluate(snapshot, source_dir=tmp_path)['status'] == 'ANALYZED'
    assert not (snapshot / 'training_attempt.json').exists()

    options = json.loads((tmp_path / 'config.json').read_text())
    case.prepare(tmp_path, options)
    with pytest.raises(ValueError, match='training attempt did not complete'):
        case.evaluate(tmp_path)


def _train_cli(output, started, fitting, release, fail):
    original_fit = case.LogisticRegression.fit

    def first_fit(estimator, *args, **kwargs):
        case.LogisticRegression.fit = original_fit
        fitting.set()
        if not release.wait(30):
            raise TimeoutError('Test did not release the fit')
        if fail:
            raise RuntimeError('Injected newer fit failure')
        return original_fit(estimator, *args, **kwargs)

    case.LogisticRegression.fit = first_fit
    sys.argv = ['case', '--output', str(output), '--stage', 'train']
    started.set()
    if fail:
        with pytest.raises(RuntimeError, match='Injected newer fit failure'):
            case.main()
    else:
        case.main()


def _evaluate_cli(output, started, finished):
    sys.argv = ['case', '--output', str(output), '--stage', 'evaluate']
    started.set()
    try:
        with pytest.raises(ValueError, match='training attempt did not complete'):
            case.main()
    finally:
        finished.set()


def test_cli_processes_wait_for_the_latest_training_attempt(prepared_case):
    mp = multiprocessing.get_context('spawn')
    processes = []

    def start(target, *args):
        started = mp.Event()
        process = mp.Process(target=target, args=(prepared_case, started, *args))
        process.start()
        processes.append(process)
        assert started.wait(30)
        return process

    older_fitting, release_older = mp.Event(), mp.Event()
    newer_fitting, release_newer = mp.Event(), mp.Event()
    evaluation_finished = mp.Event()
    receipt = prepared_case / 'training_attempt.json'
    try:
        older = start(_train_cli, older_fitting, release_older, False)
        assert older_fitting.wait(30)
        older_id = json.loads(receipt.read_text())['id']

        newer = start(_train_cli, newer_fitting, release_newer, True)
        assert not newer_fitting.wait(0.5)
        assert json.loads(receipt.read_text())['id'] == older_id
        release_older.set()
        older.join(30)
        assert older.exitcode == 0
        assert newer_fitting.wait(30)
        pending = json.loads(receipt.read_text())
        assert pending['id'] != older_id and pending['status'] == 'pending'

        evaluation = start(_evaluate_cli, evaluation_finished)
        assert not evaluation_finished.wait(0.5)
        release_newer.set()
        newer.join(30)
        evaluation.join(30)
        assert newer.exitcode == evaluation.exitcode == 0
        assert json.loads(receipt.read_text()) == pending
        assert not (prepared_case / 'predictions.csv').exists()
        assert not (prepared_case / 'metrics.json').exists()
    finally:
        for process in processes:
            if process.is_alive():
                process.kill()
            process.join(5)
            process.close()
