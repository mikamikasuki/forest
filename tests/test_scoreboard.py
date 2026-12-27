"""Measured-objective ordering without conversion to binary64."""
import unittest

from research.planning.scoreboard import compare_trials, metric_value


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


if __name__ == '__main__':
    unittest.main()
