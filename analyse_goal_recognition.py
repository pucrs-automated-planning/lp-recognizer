#!/usr/bin/env python3
"""Score three goal recognisers on the records of benchmark_goal_recognition.py.

Usage: ./analyse_goal_recognition.py segmented-output/<tag>.json

Each recogniser accepts the goals whose difference between a value with the
observations and a value without them is minimal among the candidates:

    counts     h_c - h           operator counting (Santos et al. 2021)
    counts-f2  the same with their noise filter at 20%
    skip10/20  the segmented value when 10% or 20% of the observations may be
               skipped, against seg (or against h for skip20/h)
    penalty2/4 the segmented value when a skipped observation costs 2 or 4
    segmented  seg_obs - seg     one solve of the segmented program
    seg/h      seg_obs - h       the segmented value against h
    best/h     max(seg_obs, h_c) - h
    seg/exact  seg_obs - c(G)    the segmented value against the optimal cost
    exact      c(G|O) - c(G)     optimal costs (Ramirez and Geffner's criterion)

Reported are how often the true goal is accepted, how often it is the only
accepted goal, the number of accepted goals, and the agreement with the
reference set (intersection over union).
"""

import json
import math
import statistics
import sys

RECOGNISERS = [('counts', 'h_c', 'h'), ('segmented', 'seg_obs', 'seg'),
               ('seg/h', 'seg_obs', 'h'), ('best/h', 'best_obs', 'h'),
               ('seg/exact', 'seg_obs', 'cost'), ('exact', 'cost_obs', 'cost'),
               ('counts-f2', 'h_c_f2', 'h'), ('skip10', 'seg_skip1', 'seg'),
               ('skip20', 'seg_skip2', 'seg'), ('skip20/h', 'seg_skip2', 'h'),
               ('penalty2', 'seg_pen2', 'seg'), ('penalty4', 'seg_pen4', 'seg')]


def infeasible(entry, with_obs):
    """Whether the value with the observations proves that no plan complies."""
    if with_obs in ('seg_obs', 'best_obs'):
        return entry.get('seg_obs_status') == 'infeasible'
    if with_obs.startswith(('seg_skip', 'seg_pen')):
        return entry.get(with_obs + '_status') == 'infeasible'
    if with_obs == 'cost_obs':
        return entry.get('cost_obs') is None and entry.get('exact_obs')
    return False


def accepted_goals(record, with_obs, without):
    scored = []
    for entry in record['hypotheses']:
        if infeasible(entry, with_obs):
            scored.append((math.inf, tuple(entry['goal'])))
        elif entry.get(with_obs) is not None and entry.get(without) is not None:
            scored.append((entry[with_obs] - entry[without], tuple(entry['goal'])))
    if not scored:
        return set()
    best = min(delta for delta, _ in scored)
    if best == math.inf:
        return set()
    return {goal for delta, goal in scored if delta <= best + 1e-6}


def report(title, records):
    if not records:
        return
    print('%s: %d tasks, %.1f candidate goals' % (
        title, len(records), statistics.mean(len(r['hypotheses']) for r in records)))
    for name, with_obs, without in RECOGNISERS:
        if not any(with_obs in entry for r in records for entry in r['hypotheses']):
            continue
        rows = []
        for record in records:
            accepted = accepted_goals(record, with_obs, without)
            real = tuple(record['real'])
            reference = {tuple(goal) for goal in record.get('reference') or []}
            agreement = (len(accepted & reference) / len(accepted | reference)
                         if reference else None)
            rows.append((real in accepted, accepted == {real}, len(accepted), agreement))
        n = len(rows)
        agreements = [row[3] for row in rows if row[3] is not None]
        print('  %-10s true goal accepted %5.1f%%  alone %5.1f%%  accepted goals %.2f  '
              'agreement %s' % (
                  name, 100.0 * sum(row[0] for row in rows) / n,
                  100.0 * sum(row[1] for row in rows) / n,
                  statistics.mean(row[2] for row in rows),
                  '%.3f (%d)' % (statistics.mean(agreements), len(agreements))
                  if agreements else '-'))


def main():
    records = [r for r in json.load(open(sys.argv[1]))['records'] if 'error' not in r]
    for record in records:
        for entry in record['hypotheses']:
            values = [entry.get(key) for key in ('seg_obs', 'h_c')]
            if None not in values:
                entry['best_obs'] = max(values)
    report('ALL', records)
    for kind in ('optimal', 'suboptimal', 'optimal-old-noisy', 'suboptimal-old-noisy'):
        report(kind, [r for r in records if r['job'].endswith('-' + kind)])
    for obs in ('10', '30', '50', '70', '100'):
        report('observed %s%%' % obs, [r for r in records if r['observability'] == obs])
    entries = [e for r in records for e in r['hypotheses']]
    for key in ('time_lp', 'time_seg_obs', 'time_seg', 'time_obs', 'time_planner'):
        values = [e[key] for e in entries if key in e]
        if values:
            print('%-13s per goal: median %.2f s, mean %.2f s' % (
                key, statistics.median(values), statistics.mean(values)))
    inexact = sum(1 for e in entries if not (e.get('exact_obs') and e.get('exact')))
    print('goals without exact costs: %d of %d' % (inexact, len(entries)))


if __name__ == '__main__':
    main()
