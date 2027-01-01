"""Measured-objective ordering without conversion to binary64."""
import unittest

from research.planning.scoreboard import compare_trials, metric_value
from research.validation.comparability import assess_comparability


class ScoreboardPrecisionTests(unittest.TestCase):
    def compare(self, values, direction):
        signature = {
            'dataset': 'D', 'dataset_version': 'v1', 'split': 'test',
            'evaluation_protocol': 'fixed', 'metric': 'error',
            'statistical_unit': 'object', 'budget': {'evaluations': 20},
        }
        runs = [
            {'id': str(i), 'kind': 'command', 'status': 'completed',
             'created_at': str(i), 'config': {'comparison_signature': signature},
             'metrics': {'error': value}}
            for i, value in enumerate(values)
        ]
        rows = compare_trials(runs, {'metric': 'error', 'direction': direction})
        self.assertTrue(all(row['comparison_eligible'] for row in rows))
        self.assertEqual([row['value'] for row in rows], values)
        self.assertEqual([type(row['value']) for row in rows], [type(value) for value in values])
        return rows

    def test_minimum_distinguishes_consecutive_integers(self):
        n = 2 ** 53
        rows = self.compare([n + 1, n, n], 'min')
        self.assertEqual([row['disposition'] for row in rows],
                         ['baseline', 'improved', 'no_improvement'])
        self.assertEqual([row['comparator_run_id'] for row in rows], [None, '0', '1'])

    def test_maximum_distinguishes_consecutive_integers(self):
        n = 2 ** 53
        rows = self.compare([n, n + 1, n + 1], 'max')
        self.assertEqual([row['disposition'] for row in rows],
                         ['baseline', 'improved', 'no_improvement'])
        self.assertEqual([row['comparator_run_id'] for row in rows], [None, '0', '1'])

    def test_integral_float_comparison_and_arbitrary_integer_size(self):
        n = 2 ** 53
        rows = self.compare([float(n), n + 1, 10 ** 400], 'max')
        self.assertEqual([row['disposition'] for row in rows],
                         ['baseline', 'improved', 'improved'])

    def test_invalid_objectives_are_not_measurements(self):
        for value in (True, False, None, '1', float('nan'), float('inf'), -float('inf')):
            with self.subTest(value=value), self.assertRaises(ValueError):
                metric_value({'error': value}, 'error')
        self.assertEqual(metric_value({'error': -0.25}, 'error'), -0.25)

    def test_command_requires_explicit_receipt_or_scientific_elapsed_scope(self):
        shared = {'kind': 'command', 'status': 'completed', 'config': {}}
        historical = {**shared, 'id': 'old', 'metrics': {'elapsed': 999}}
        scoped = {**shared, 'id': 'new', 'metrics': {
            'elapsed': 0.5,
            'command_exit_code': 0,
            'execution_metrics': {'elapsed': 0.5, 'command_exit_code': 0},
            'observed_metrics': {'elapsed': 999, 'execution_metrics': {'fake': 7}},
        }}
        for metric, values in (
            ('elapsed', [None, None]),
            ('command_exit_code', [None, None]),
            ('observed_metrics.elapsed', [None, 999]),
            ('execution_metrics/elapsed', [None, 0.5]),
            ('execution_metrics/fake', [None, None]),
            ('observed_metrics/execution_metrics/fake', [None, 7]),
        ):
            with self.subTest(metric=metric):
                rows = compare_trials([historical, scoped], {'metric': metric})
                self.assertEqual([row['value'] for row in rows], values)

        signature = {'dataset': 'D', 'dataset_version': 'v1', 'split': 'test',
                     'evaluation_protocol': 'fixed', 'statistical_unit': 'object',
                     'budget': {'evaluations': 20}}
        ranked = [
            {**scoped, 'config': {'comparison_signature': signature}},
            {**scoped, 'id': 'second', 'config': {'comparison_signature': signature},
             'metrics': {'elapsed': 0.2, 'execution_metrics': {'elapsed': 0.2},
                         'observed_metrics': {'elapsed': 1000}}},
        ]
        ambiguous = assess_comparability(ranked, {'metric': 'elapsed'})
        self.assertFalse(ambiguous['directly_comparable'])
        self.assertTrue(all('metric_scope' in row['missing_fields']
                            for row in ambiguous['declarations']))
        for metric, expected in (
            ('execution_metrics/elapsed', 'improved'),
            ('observed_metrics/elapsed', 'no_improvement'),
        ):
            rows = compare_trials(ranked, {'metric': metric, 'direction': 'min'})
            self.assertEqual([row['disposition'] for row in rows], ['baseline', expected])
            self.assertTrue(all(row['comparison_eligible'] for row in rows))
            self.assertTrue(assess_comparability(ranked, {'metric': metric})['directly_comparable'])

        # Experiments and remote command backends keep their existing semantics.
        for unrelated in (
            {**historical, 'kind': 'experiment'},
            {**historical, 'config': {'execution_backend': 'container'}},
            {**historical, 'config': {'remote': {'hostname': 'example.invalid'}}},
        ):
            (row,) = compare_trials([unrelated], {'metric': 'elapsed'})
            self.assertEqual(row['value'], 999)

    def test_modified_run_cannot_confirm_or_create_an_exploratory_group(self):
        config = {'comparison_signature': {
            'dataset': 'A', 'dataset_version': 'v1', 'split': 'test',
            'evaluation_protocol': 'fixed', 'metric': 'error',
            'statistical_unit': 'object', 'budget': {'evaluations': 20},
        }, 'evaluation_context': {'classification': 'independent_confirmation'}}
        run = {'id': 'edited', 'kind': 'experiment', 'status': 'completed',
               'config': config, 'metrics': {'error': 0.1},
               'resource': {'configuration_changed_after_execution': True},
               'numerical_verification': {'ready': True}, 'verification_status': 'accepted'}
        (row,) = compare_trials([run], {'metric': 'error', 'exploratory_grouping': True})
        self.assertEqual(row['value'], 0.1)
        self.assertFalse(row['comparison_eligible'])
        self.assertFalse(row['conditions'])
        self.assertFalse(row.get('exploratory_group'))
        self.assertFalse(row['independent_held_out_confirmation'])
        self.assertIsNone(row['comparator_run_id'])


if __name__ == '__main__':
    unittest.main()
