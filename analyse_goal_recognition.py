#!/usr/bin/env python3
"""Score goal recognition with segmented costs against the reference sets.

Usage: ./analyse_goal_recognition.py segmented-output/<tag>.json

A goal is accepted when its cost difference c(goal | observations) - c(goal)
is minimal among the candidates (Ramírez and Geffner's criterion). Reported
are how often the true goal is accepted, the number of accepted goals, and the
agreement with the reference set (intersection over union).
"""

import json
import math
import statistics
import sys


def accepted_goals(record):
    scored = []
    for entry in record['hypotheses']:
        if entry.get('cost') is None:
            continue
        if entry.get('cost_obs') is None:
            delta = math.inf if entry.get('exact_obs') else None
        else:
            delta = entry['cost_obs'] - entry['cost']
        if delta is not None:
            scored.append((delta, tuple(entry['goal'])))
    if not scored:
        return set(), None
    best = min(delta for delta, _ in scored)
    if best == math.inf:
        return set(), best
    return {goal for delta, goal in scored if delta <= best + 1e-6}, best


def report(title, records):
    if not records:
        return
    rows = []
    for record in records:
        accepted, best = accepted_goals(record)
        real = tuple(record['real'])
        reference = {tuple(goal) for goal in record.get('reference') or []}
        exact = all(entry.get('exact_obs') and entry.get('exact')
                    for entry in record['hypotheses'])
        agreement = None
        if reference:
            agreement = len(accepted & reference) / len(accepted | reference)
        rows.append((real in accepted, len(accepted), agreement, exact, record['time'],
                     len(record['hypotheses'])))
    n = len(rows)
    with_reference = [row[2] for row in rows if row[2] is not None]
    print('%-22s tasks %4d  true goal accepted %5.1f%%  accepted goals %.2f of %.1f  '
          'agreement %s  all costs exact %5.1f%%  time/task %.1f s'
          % (title, n, 100.0 * sum(row[0] for row in rows) / n,
             statistics.mean(row[1] for row in rows),
             statistics.mean(row[5] for row in rows),
             '%.3f (%d)' % (statistics.mean(with_reference), len(with_reference))
             if with_reference else '-',
             100.0 * sum(row[3] for row in rows) / n,
             statistics.mean(row[4] for row in rows)))


def main():
    records = [r for r in json.load(open(sys.argv[1]))['records'] if 'error' not in r]
    report('ALL', records)
    for kind in ('optimal', 'suboptimal', 'optimal-old-noisy', 'suboptimal-old-noisy'):
        report(kind, [r for r in records if r['job'].endswith('-' + kind)])
    for obs in ('10', '30', '50', '70', '100'):
        report('observed %s%%' % obs, [r for r in records if r['observability'] == obs])


if __name__ == '__main__':
    main()
