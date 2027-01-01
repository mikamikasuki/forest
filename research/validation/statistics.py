"""Independent computations from observed result files, with explicit units."""
from __future__ import annotations

import csv
from contextlib import nullcontext
from decimal import Decimal
from fractions import Fraction
import io
import json
import math
from pathlib import Path

import numpy as np

from research.paper.evidence import _numbers


def paired_score(value):
    """Keep the decimal measurement exact until its paired effect is formed."""
    approximate = float(value)
    if not math.isfinite(approximate):
        raise ValueError('Nonfinite observed scores cannot be silently omitted')
    exact = Decimal(value)
    if approximate == 0 and exact:
        raise ValueError('Observed score is below the supported floating-point range')
    return Fraction(exact)


def paired_unit_statistics(groups, direction):
    """Round the absolute means and the paired differences separately."""
    means = [tuple(sum(values) / len(values) for values in zip(*groups[key]))
             for key in sorted(groups)]
    scores = np.array(means, dtype=float)
    sign = 1 if direction == 'lower' else -1
    differences = np.array([(baseline - candidate) * sign
                            for baseline, candidate in means], dtype=float)
    return scores, differences


def _finite_row_means(values):
    """Keep NumPy's ordinary path, but sum extreme finite rows exactly."""
    rows = np.atleast_2d(values)
    with np.errstate(over='ignore', invalid='ignore'):
        means = rows.mean(axis=1)
    # Even successful floating sums can lose cancellation if the absolute
    # sum can overflow; exact arithmetic is reserved for that rare regime.
    risky = np.max(np.abs(rows), axis=1) >= np.finfo(float).max / rows.shape[1]
    for index in np.flatnonzero(risky | ~np.isfinite(means)):
        means[index] = float(sum(Fraction(float(value)) for value in rows[index]) / rows.shape[1])
    return means


def _finite_quantiles(values, quantiles):
    """Avoid overflow in linear interpolation across extreme endpoints."""
    with np.errstate(over='ignore', invalid='ignore'):
        result = np.quantile(values, quantiles)
    if not np.isfinite(result).all():
        ordered = np.sort(values)
        for index in np.flatnonzero(~np.isfinite(result)):
            rank = (len(ordered) - 1) * quantiles[index]
            lower = int(rank)
            upper = min(lower + 1, len(ordered) - 1)
            weight = Fraction(rank - lower)
            result[index] = float((1 - weight) * Fraction(float(ordered[lower]))
                                  + weight * Fraction(float(ordered[upper])))
    return result


def paired_csv(path, *, unit_column, baseline_column, candidate_column,
               direction='lower', confidence=0.95, bootstrap_samples=5000, seed=0,
               meaningful_effect=0.0, output=None, input_stream=None):
    """Paired cluster bootstrap of unit-average score differences.

    Repeated observations of a unit remain together. Inference conditions on
    the evaluated fitted models; rows are not claimed to be training replicas.
    Positive improvement always means the candidate is better.
    """
    if direction not in {'lower', 'higher'}:
        raise ValueError('direction must be lower or higher')
    if not 0 < confidence < 1 or bootstrap_samples < 100:
        raise ValueError('Specify confidence in (0, 1) and at least 100 bootstrap draws')
    if not math.isfinite(meaningful_effect) or meaningful_effect < 0:
        raise ValueError('meaningful_effect must be finite and nonnegative')
    if len({unit_column, baseline_column, candidate_column}) != 3:
        raise ValueError('Paired analysis requires distinct identity and score columns')
    groups = {}
    with (Path(path).open(newline='') if input_stream is None else
          nullcontext(input_stream)) as stream:
        try:
            rows = csv.DictReader(stream, strict=True)
            fieldnames = rows.fieldnames or []
            if len(fieldnames) != len(set(fieldnames)):
                raise ValueError('Duplicate CSV column names')
            if not {unit_column, baseline_column, candidate_column} <= set(fieldnames):
                raise ValueError('Observed CSV is missing requested pairing or score columns')
            for row in rows:
                if None in row or any(value is None for value in row.values()):
                    raise ValueError(f'CSV row {rows.line_num} width differs from its header')
                unit = row[unit_column]
                if not unit.strip():
                    raise ValueError('Every observation needs a pairing identity')
                baseline, candidate = paired_score(row[baseline_column]), paired_score(row[candidate_column])
                groups.setdefault(unit, []).append((baseline, candidate))
        except csv.Error as exc:
            raise ValueError(f'Malformed paired CSV: {exc}') from exc
    if len(groups) < 2:
        raise ValueError('Paired cluster inference requires at least two distinct units')
    try:
        scores, differences = paired_unit_statistics(groups, direction)
    except OverflowError as exc:
        raise ValueError('Paired effect exceeds the supported floating-point range') from exc
    if not np.isfinite(scores).all() or not np.isfinite(differences).all():
        raise ValueError('Paired effect exceeds the supported floating-point range')
    rng = np.random.default_rng(seed)
    bootstrap = np.empty(bootstrap_samples)
    # Bounded batches keep resampling usable for large observed datasets.
    batch_size = max(1, min(256, 1_000_000 // len(scores)))
    for start in range(0, bootstrap_samples, batch_size):
        count = min(batch_size, bootstrap_samples - start)
        indices = rng.integers(0, len(scores), size=(count, len(scores)))
        bootstrap[start:start + count] = _finite_row_means(differences[indices])
    alpha = (1 - confidence) / 2
    low, high = _finite_quantiles(bootstrap, [alpha, 1 - alpha])
    baseline_mean = _finite_row_means(scores[:, 0])[0]
    candidate_mean = _finite_row_means(scores[:, 1])[0]
    improvement = _finite_row_means(differences)[0]
    if not all(math.isfinite(value) for value in (baseline_mean, candidate_mean, improvement, low, high)):
        raise ValueError('Paired statistics exceed the supported floating-point range')
    result = {'status': 'ANALYZED', 'evidence_label': 'MEASURED', 'method': 'paired_unit_cluster_percentile_bootstrap',
              'source_file': str(Path(path).resolve()), 'unit_column': unit_column,
              'unit_count': len(groups), 'observation_count': sum(len(v) for v in groups.values()),
              'baseline_column': baseline_column, 'candidate_column': candidate_column,
              'baseline_mean': float(baseline_mean), 'candidate_mean': float(candidate_mean),
              'improvement': float(improvement), 'ci_low': float(low), 'ci_high': float(high),
              'confidence': confidence, 'bootstrap_samples': bootstrap_samples, 'seed': seed,
              'meaningful_effect': meaningful_effect,
              'ci_excludes_no_improvement': bool(low > 0),
              'ci_exceeds_meaningful_effect': bool(low > meaningful_effect),
              'statistical_scope': 'Equal-weighted independent unit clusters; conditional on observed fitted models',
              'assumptions_to_review': ['Units are independently sampled at the declared unit level',
                                         'Both methods use the same evaluation units',
                                         'Evaluation data was not used for candidate selection'],
              'reproducibility_status': 'No experiment rerun performed by this analysis'}
    if output:
        destination = Path(output)
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_text(json.dumps(result, indent=2, allow_nan=False))
    return result


def numeric_isclose(a, b, *, absolute_tolerance=0.0, relative_tolerance=0.0):
    """Compare finite measurements without rounding JSON integers to floats."""
    if isinstance(a, int) or isinstance(b, int):
        left, right = Fraction(a), Fraction(b)
        tolerance = max(Fraction(absolute_tolerance),
                        Fraction(relative_tolerance) * max(abs(left), abs(right)))
        return abs(left - right) <= tolerance
    return math.isclose(a, b, abs_tol=absolute_tolerance, rel_tol=relative_tolerance)


def numeric_difference(a, b):
    """Keep integer precision before rendering a mixed numeric difference."""
    if isinstance(a, int) != isinstance(b, int):
        try:
            return float(abs(Fraction(a) - Fraction(b)))
        except OverflowError:
            pass  # Preserve the existing infinite-float difference on overflow.
    return abs(a - b)


def compare_result_files(original, repeated, *, absolute_tolerance=0.0, relative_tolerance=0.0,
                         pointers=None, output=None):
    """Compare actual result files without content digests or locked artifacts.

    A numerical match alone does not establish that a second experiment ran.
    Caller links distinct run receipts and the relevant environment separately.
    """
    if any(not math.isfinite(t) or t < 0 for t in (absolute_tolerance, relative_tolerance)):
        raise ValueError('Comparison tolerances must be finite and nonnegative')
    left = dict(_numbers(json.loads(Path(original).read_text())))
    right = dict(_numbers(json.loads(Path(repeated).read_text())))
    selected = sorted(set(pointers) if pointers is not None else set(left) | set(right))
    if not selected:
        raise ValueError('No numeric results selected for comparison')
    comparisons = []
    for pointer in selected:
        a, b = left.get(pointer), right.get(pointer)
        present = pointer in left and pointer in right
        match = present and numeric_isclose(a, b, absolute_tolerance=absolute_tolerance,
                                           relative_tolerance=relative_tolerance)
        comparisons.append({'pointer': pointer, 'original': a, 'repeated': b,
                            'absolute_difference': numeric_difference(a, b) if present else None,
                            'matches': match, 'present_in_both': present})
    result = {'status': 'NUMERIC_MATCH' if all(c['matches'] for c in comparisons) else 'NUMERIC_DIFFERENCE',
              'original_file': str(Path(original).resolve()), 'repeated_file': str(Path(repeated).resolve()),
              'absolute_tolerance': absolute_tolerance, 'relative_tolerance': relative_tolerance,
              'comparison_count': len(comparisons), 'comparisons': comparisons,
              'verification_scope': 'Actual numeric artifact comparison; distinct execution and environment must be reviewed separately'}
    if output:
        destination = Path(output)
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_text(json.dumps(result, indent=2))
    return result
